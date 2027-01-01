#!/usr/bin/env python3
"""A fake `gh` CLI (LPC_GH_BIN=<this file>): `gh auth token` prints $FAKEGH_TOKEN, or fails like gh when signed out."""
import os
import sys

if sys.argv[1:3] == ["auth", "token"]:
    t = os.environ.get("FAKEGH_TOKEN")
    if not t:
        sys.stderr.write("no oauth token found for github.com\n")
        sys.exit(1)
    print(t)
    sys.exit(0)
if sys.argv[1:3] == ["auth", "logout"]:
    sys.exit(0)
sys.stderr.write("fake gh: unknown %s\n" % sys.argv[1:])
sys.exit(2)
